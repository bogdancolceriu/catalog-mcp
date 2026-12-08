"""The catalog: table and metric metadata kept as YAML files in the repository.

The YAML is the single source of truth. The build reads it to decide the physical schema and
which columns are personal data, the validator checks the warehouse against it, and the MCP
server uses it to explain the data to the assistant.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

IDENTIFIER = r"^[a-z][a-z0-9_]*$"
COLUMN_REF = r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$"
_TYPE_ALIASES = {
    "INT": "INTEGER",
    "INT4": "INTEGER",
    "INT8": "BIGINT",
    "TEXT": "VARCHAR",
    "STRING": "VARCHAR",
}


class CatalogError(Exception):
    """The YAML files are missing, malformed or inconsistent with each other."""


def normalise_type(value: str) -> str:
    """Write a SQL type the way DuckDB reports it, e.g. 'decimal(10, 2)' -> 'DECIMAL(10,2)'."""
    compact = re.sub(r"\s+", "", value.upper())
    return _TYPE_ALIASES.get(compact, compact)


class _Strict(BaseModel):
    # A typo in a YAML key ("descripton") must fail loudly instead of being silently ignored.
    model_config = ConfigDict(extra="forbid")


class Column(_Strict):
    name: str = Field(pattern=IDENTIFIER)
    type: str
    description: str = Field(min_length=1)
    pii: bool = False
    tests: list[Literal["unique", "not_null"]] = []
    accepted_values: list[str] | None = None
    references: str | None = Field(default=None, pattern=COLUMN_REF)

    @field_validator("type")
    @classmethod
    def _normalise(cls, value: str) -> str:
        return normalise_type(value)


class Table(_Strict):
    name: str = Field(pattern=IDENTIFIER)
    kind: Literal["table", "view"] = "table"
    description: str = Field(min_length=1)
    grain: list[str]
    owner: str
    domain: str
    tags: list[str] = []
    synonyms: list[str] = []
    sql: str | None = None
    time_dimension: str | None = None
    dimensions: list[str] = []
    columns: list[Column] = Field(min_length=1)

    @field_validator("grain", mode="before")
    @classmethod
    def _grain_as_list(cls, value: object) -> object:
        return [value] if isinstance(value, str) else value

    @model_validator(mode="after")
    def _check_consistency(self) -> Table:
        names = [column.name for column in self.columns]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate columns: {duplicates}")
        if (self.kind == "view") != (self.sql is not None):
            raise ValueError("a view needs `sql`, and only views may have it")
        published = {column.name for column in self.published_columns}
        used = [*self.grain, *self.dimensions, *([self.time_dimension] if self.time_dimension else [])]
        for name in used:
            if name not in published:
                raise ValueError(f"'{name}' is used as grain or dimension but is not a published column")
        return self

    @property
    def published_columns(self) -> list[Column]:
        """Columns that exist in the serving warehouse."""
        return [column for column in self.columns if not column.pii]

    @property
    def withheld_columns(self) -> list[Column]:
        """Personal data: documented here, never loaded into the serving warehouse."""
        return [column for column in self.columns if column.pii]

    def column(self, name: str) -> Column | None:
        return next((column for column in self.columns if column.name == name), None)


class Metric(_Strict):
    name: str = Field(pattern=IDENTIFIER)
    label: str
    description: str = Field(min_length=1)
    model: str
    expression: str
    filter: str | None = None
    unit: Literal["RON", "count", "ratio"]
    owner: str
    synonyms: list[str] = []


class _MetricsFile(_Strict):
    metrics: list[Metric]


@dataclass(frozen=True)
class SearchHit:
    kind: Literal["table", "column", "metric"]
    name: str
    table: str | None
    description: str
    score: float


@dataclass(frozen=True)
class Catalog:
    tables: dict[str, Table]
    metrics: dict[str, Metric]

    @classmethod
    def load(cls, root: Path) -> Catalog:
        """Read `tables/*.yml` and `metrics.yml` under `root` and check they fit together."""
        root = Path(root)
        table_files = sorted((root / "tables").glob("*.yml"))
        if not table_files:
            raise CatalogError(f"No table files found in {root / 'tables'}")

        tables: dict[str, Table] = {}
        for path in table_files:
            table = _parse(Table, path)
            if table.name != path.stem:
                raise CatalogError(f"{path}: the file must be named after the table ({table.name}.yml)")
            tables[table.name] = table

        metrics_file = _parse(_MetricsFile, root / "metrics.yml")
        metrics: dict[str, Metric] = {}
        for metric in metrics_file.metrics:
            if metric.name in metrics:
                raise CatalogError(f"metrics.yml: metric '{metric.name}' is defined twice")
            model = tables.get(metric.model)
            if model is None:
                raise CatalogError(f"metrics.yml: metric '{metric.name}' uses unknown model '{metric.model}'")
            if model.time_dimension is None:
                raise CatalogError(
                    f"metrics.yml: model '{model.name}' of '{metric.name}' has no time_dimension"
                )
            metrics[metric.name] = metric

        catalog = cls(tables=tables, metrics=metrics)
        catalog._check_references()
        return catalog

    def _check_references(self) -> None:
        for table in self.tables.values():
            for column in table.columns:
                if column.references is None:
                    continue
                target_table, target_column = column.references.split(".")
                target = self.tables.get(target_table)
                if target is None or target_column not in {c.name for c in target.published_columns}:
                    raise CatalogError(
                        f"{table.name}.{column.name} references {column.references}, "
                        "which is not a published column"
                    )

    @property
    def base_tables(self) -> list[Table]:
        return [table for table in self.tables.values() if table.kind == "table"]

    @property
    def views(self) -> list[Table]:
        return [table for table in self.tables.values() if table.kind == "view"]

    def metrics_on(self, table_name: str) -> list[Metric]:
        return [metric for metric in self.metrics.values() if metric.model == table_name]

    def search(self, query: str, limit: int = 10) -> list[SearchHit]:
        """Keyword search over table, column and metric names, descriptions and synonyms."""
        terms = _terms(query)
        if not terms:
            return []
        hits: list[SearchHit] = []
        for table in self.tables.values():
            score = _score(
                terms, [table.name, *table.synonyms], [table.description, table.domain, *table.tags]
            )
            if score:
                hits.append(SearchHit("table", table.name, None, table.description, score))
            for column in table.published_columns:
                text = [column.description, *(column.accepted_values or [])]
                score = _score(terms, [column.name], text)
                if score:
                    hits.append(SearchHit("column", column.name, table.name, column.description, score))
        for metric in self.metrics.values():
            # A metric also matches the dimensions it can be broken down by ("revenue by city").
            dimensions = self.tables[metric.model].dimensions
            score = _score(
                terms, [metric.name, metric.label, *metric.synonyms], [metric.description, *dimensions]
            )
            if score:
                hits.append(SearchHit("metric", metric.name, metric.model, metric.description, score))
        kind_order = {"metric": 0, "table": 1, "column": 2}
        hits.sort(key=lambda hit: (-hit.score, kind_order[hit.kind], hit.table or "", hit.name))
        return hits[:limit]


_ModelT = TypeVar("_ModelT", bound=_Strict)


def _parse(model: type[_ModelT], path: Path) -> _ModelT:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CatalogError(f"Missing catalog file: {path}") from exc
    except yaml.YAMLError as exc:
        raise CatalogError(f"{path}: invalid YAML: {exc}") from exc
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise CatalogError(f"{path}: {exc}") from exc


_STOPWORDS = {
    "a", "an", "and", "are", "by", "do", "does", "for", "from", "how", "in", "is", "many", "much",
    "of", "on", "or", "our", "per", "the", "to", "we", "what", "which", "with",
}  # fmt: skip


def _terms(text: str) -> set[str]:
    words = re.findall(r"\w+", text.lower())
    return {_stem(word) for word in words if word not in _STOPWORDS}


def _stem(word: str) -> str:
    # Crude, but enough to match "orders" with "order" and "returns" with "return".
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def _score(terms: set[str], names: list[str], texts: list[str]) -> float:
    name_term_sets = [_terms(name.replace("_", " ")) for name in names]
    name_terms = set().union(*name_term_sets)
    text_terms = set().union(*(_terms(text) for text in texts))
    # The whole query is exactly a name or synonym ("basket size", "retururi"): strongest signal.
    score = 3.0 if terms in name_term_sets else 0.0
    for term in terms:
        if term in name_terms:
            score += 3
        elif len(term) >= 4 and any(name.startswith(term) for name in name_terms):
            score += 2
        if term in text_terms:
            score += 1
    return score


def table_markdown(table: Table, row_count: int | None = None, metrics: list[Metric] | None = None) -> str:
    """Human-readable documentation of one table, served as an MCP resource."""
    lines = [f"# {table.name} ({table.kind})", "", table.description, ""]
    lines.append(f"- Grain: one row per {', '.join(table.grain)}")
    lines.append(f"- Owner: {table.owner} (domain: {table.domain})")
    if table.tags:
        lines.append(f"- Tags: {', '.join(table.tags)}")
    if row_count is not None:
        lines.append(f"- Rows: {row_count:,}")
    lines += ["", "| Column | Type | Description |", "| --- | --- | --- |"]
    for column in table.published_columns:
        extra = []
        if column.references:
            extra.append(f"references {column.references}")
        if column.accepted_values:
            extra.append("values: " + ", ".join(column.accepted_values))
        suffix = f" ({'; '.join(extra)})" if extra else ""
        lines.append(f"| {column.name} | {column.type} | {column.description}{suffix} |")
    if table.withheld_columns:
        withheld = ", ".join(column.name for column in table.withheld_columns)
        lines += ["", f"Withheld as personal data, not queryable here: {withheld}."]
    if metrics:
        lines += ["", "Metrics computed on this model: " + ", ".join(metric.name for metric in metrics) + "."]
    if table.sql:
        lines += ["", "```sql", table.sql.strip(), "```"]
    return "\n".join(lines) + "\n"


def metrics_markdown(catalog: Catalog) -> str:
    """Human-readable list of every metric with its exact definition."""
    lines = ["# Metrics", ""]
    for metric in catalog.metrics.values():
        model = catalog.tables[metric.model]
        lines += [
            f"## {metric.label} (`{metric.name}`)",
            "",
            metric.description,
            "",
            f"- Unit: {metric.unit}",
            f"- Definition: `{metric.expression}` on `{metric.model}`"
            + (f" where `{metric.filter}`" if metric.filter else ""),
            f"- Dimensions: {', '.join(model.dimensions)}; time dimension: {model.time_dimension}",
            f"- Owner: {metric.owner}",
            "",
        ]
    return "\n".join(lines)
