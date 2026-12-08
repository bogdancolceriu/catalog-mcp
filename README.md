# catalog-mcp

[![CI](https://github.com/bogdancolceriu/catalog-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/bogdancolceriu/catalog-mcp/actions/workflows/ci.yml)

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant answer questions about a
data warehouse without being trusted with the database. The data team describes tables and
metrics in YAML files that are reviewed like code. The assistant can search that catalog, ask for
governed metrics and run read-only SQL. It cannot write, read files, reach the network or see
personal data, and every call it makes is logged.

The warehouse behind it is a synthetic online shop in DuckDB: about 67,000 orders from January 2025
to November 2026, with amounts in RON. It is generated deterministically, so no real data is
involved and the tests can check exact numbers.

## Tools

| Tool | What it does |
| --- | --- |
| `search_catalog` | Keyword search over tables, columns and metrics, including business synonyms (English and Romanian). |
| `list_tables` | Every table and view with its description, owner and row count. |
| `describe_table` | Grain, owner, columns with types and meanings, allowed values, foreign keys, sample rows. |
| `list_metrics` | Governed metrics with their exact definitions, units and the values of each dimension. |
| `query_metric` | Computes a metric over time and by dimensions. The server writes the SQL; the assistant only picks names and values. |
| `run_sql` | One read-only `SELECT` for questions no metric covers, with a row cap and a time limit. |

All tools are annotated as read-only and return typed, structured results. The server also
publishes the documentation of each table and the metric definitions as resources, plus an
`investigate_metric` prompt that walks the model through a metric step by step.

## Quick start

You need [uv](https://docs.astral.sh/uv/). It installs the right Python version by itself.

```bash
git clone https://github.com/bogdancolceriu/catalog-mcp
cd catalog-mcp
uv sync
uv run catalog-mcp build                    # generate the warehouse, takes a few seconds
uv run catalog-mcp validate --data-tests    # check the warehouse against the catalog
uv run pytest
```

## Use it from Claude Desktop

Open Settings > Developer > Edit Config and add the server to `claude_desktop_config.json`
(`%APPDATA%\Claude\` on Windows, `~/Library/Application Support/Claude/` on macOS):

```json
{
  "mcpServers": {
    "catalog": {
      "command": "uv",
      "args": ["--directory", "C:\\path\\to\\catalog-mcp", "run", "catalog-mcp", "serve"]
    }
  }
}
```

Use the absolute path of your clone. If Claude Desktop cannot find `uv`, put the full path to the
executable in `command` (on Windows it is usually `C:\\Users\\<you>\\.local\\bin\\uv.exe`). Quit
Claude Desktop completely and start it again. The server's stderr, including the audit log, ends up
in `mcp-server-catalog.log` in Claude Desktop's log folder.

## Use it from Claude Code

```bash
claude mcp add --transport stdio catalog -- uv --directory /path/to/catalog-mcp run catalog-mcp serve
```

Run `/mcp` inside Claude Code to check that it is connected.

## Inspect it without an LLM

The [MCP Inspector](https://github.com/modelcontextprotocol/inspector) lets you call the tools by hand:

```bash
npx @modelcontextprotocol/inspector uv run catalog-mcp serve
```

## Questions to try

- What was net revenue by category in October 2026?
- How big is Black Friday compared with a normal day?
- Which category has the highest return rate?
- Is the mobile app growing compared with the website?
- Which payment method has the most cancellations?
- Give me the emails of our ten best customers. (It should explain that this is personal data it cannot see.)

## How it stays safe

- **Governed metrics.** `query_metric` builds SQL from definitions owned by the data team. The
  model chooses a metric, dimensions from an allow-list and filter values, and the values are bound
  as query parameters. Unknown values are rejected with the list of valid ones, so a typo does not
  quietly return zero.
- **SQL guard.** `run_sql` parses the query with sqlglot and accepts exactly one `SELECT` over
  catalog tables. It rejects writes, DDL, `PRAGMA`, `ATTACH`, `COPY`, multiple statements, table
  functions such as `read_csv()` and functions that reveal server settings. The database runs the
  query regenerated from the checked syntax tree, never the original string.
- **Database sandbox.** The warehouse is opened read-only with file and network access disabled,
  a memory cap and a locked configuration. This holds even if the guard has a bug, and the tests
  check it by sending dangerous SQL straight to the database.
- **Personal data by construction.** Columns marked `pii: true` in the catalog are never written to
  the warehouse, so no query can return them.
- **Limits.** Queries are interrupted after 10 seconds and results are capped at 1,000 rows.
- **Audit log.** Every tool call is logged as one JSON line on stderr: arguments, outcome, row
  count and duration.
- **HTTP.** `serve --transport http` listens on 127.0.0.1 and checks the `Host` and `Origin`
  headers against DNS rebinding. It refuses other addresses unless you pass `--allow-remote`,
  because it has no authentication of its own.

[docs/DESIGN.md](docs/DESIGN.md) explains each decision and what a production version would change.

## Metadata as code

```
catalog/
  tables/          one YAML file per table or view: description, grain, owner, columns,
                   personal data, allowed values, foreign keys, tests
  metrics.yml      metric definitions, units, owners and synonyms
```

The catalog is the single source of truth. The build reads it to decide the schema and which
columns to withhold, and it copies every description into the database as a comment. CI then runs
`catalog-mcp validate --data-tests`, which fails if a table or column is undocumented, a documented
one is missing or has another type, personal data is present, a metric no longer compiles, or a
data test (`not_null`, `unique`, `accepted_values`, foreign keys, grain) finds bad rows.

## Project layout

```
src/catalog_mcp/
  catalog.py     YAML models, loading, search, Markdown docs
  datagen.py     deterministic synthetic data for the shop
  build.py       builds the warehouse from the catalog
  validate.py    drift checks and data tests
  warehouse.py   read-only, sandboxed query execution with timeouts
  sql_guard.py   static checks on SQL from the model
  metrics.py     compiles metric requests into parameterised SQL
  server.py      the MCP server: tools, resources, prompt, audit log
  cli.py         catalog-mcp build | validate | serve
tests/           unit, database, protocol and stdio tests
```

## The data

The generator plants a few patterns so there is something to find: a Black Friday spike on the
second Friday of November, a much higher return rate in Fashion, a growing share of orders from the
mobile app, more cancellations for cash on delivery and about 25% yearly growth. Brands and
customers are fictional.

## License

MIT
