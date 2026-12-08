# Design notes

## The problem

BI teams want to ask questions about their data in plain language. Handing an LLM a database
connection fails in predictable ways:

1. **It invents metric definitions.** Is revenue counted before or after returns? With or without
   vouchers? Two people ask the same question and get two different numbers.
2. **It joins tables the wrong way.** Joining orders to order lines and summing an order-level
   column double counts it, and the result still looks plausible.
3. **It can be steered.** A user, or text stored in the data, can ask it to run something it should
   not: a write, a file read, a very expensive query.
4. **Personal data ends up in a chat transcript** that is stored somewhere the data team does not
   control.

[MCP](https://modelcontextprotocol.io) standardises how an assistant discovers and calls tools, so
one server works in Claude Desktop, Claude Code and any other MCP client. The interesting part is
what those tools allow, and that is what this project is about.

## Architecture

```mermaid
flowchart LR
    Y["catalog/*.yml<br/>metadata as code"] --> B[build.py]
    G["datagen.py<br/>synthetic source data"] --> B
    B -->|published columns only| W[("warehouse.duckdb")]
    Y --> V["validate.py<br/>runs in CI"]
    V --> W
    C["MCP client<br/>Claude Desktop, Claude Code"] <-->|stdio or HTTP| S[server.py]
    Y --> S
    S --> M["metrics.py<br/>governed metrics"]
    S --> Q["sql_guard.py<br/>allow-list parser"]
    M --> X["warehouse.py<br/>read-only sandbox"]
    Q --> X
    X --> W
```

## Decisions

### 1. Metrics are defined once, by the data team

`metrics.yml` holds the SQL expression, filter, unit and owner of every metric. Through
`query_metric` the model chooses a metric, dimensions from an allow-list, filter values and dates.
Dimension names are checked before they become part of the query, and every value is bound as a
parameter, so there is nothing to inject. The metric is computed on a single model
(`order_lines`) at a known grain, which removes the fan-out problem for every metric at once.

Each result includes the SQL that produced it. The user can see how a number was made, and the
model can quote it.

### 2. Free SQL is allowed, but checked twice

Some questions have no metric, so `run_sql` exists. Two independent layers protect it.

**The guard** (`sql_guard.py`) parses the query with sqlglot and works from an allow-list: exactly
one statement, which must be a query; every table must be a catalog table or a CTE defined in the
same query; no table functions; no functions that reveal configuration. A deny-list of dangerous
keywords would always miss something, while an allow-list fails closed. The database then runs the
SQL regenerated from the checked syntax tree, without comments, rather than the original string. If
sqlglot and DuckDB ever disagree about how to read a string, DuckDB still only receives what the
guard actually checked.

**The sandbox** (`warehouse.py`) does not trust the guard. DuckDB opens the file read-only with
`enable_external_access = false` (no `read_csv`, `COPY`, `ATTACH` or `INSTALL`), a memory limit, and
`lock_configuration = true`, so no statement can switch those settings back. Each query gets its own
cursor and a timer that interrupts it after 10 seconds. `tests/test_sandbox.py` sends dangerous SQL
directly to this layer, skipping the guard, to prove it holds on its own.

### 3. Personal data is removed at build time, not filtered at query time

Filtering personal data at query time means proving that no query can reach a column. With
`SELECT *`, views, or DuckDB returning a whole row as a struct when you select a table alias, that
proof gets fragile. Columns marked `pii: true` in the catalog are simply never written to the
warehouse, so the question does not arise. The catalog still documents them, which lets the server
tell the model why it cannot answer ("dim_customers.email is personal data") instead of leaving it
to guess from a "column not found" error.

Hashing was rejected as the default: a hashed email is pseudonymised, and pseudonymised data is
still personal data under GDPR.

### 4. Errors are written for the model

Anticipated failures raise `ToolError`, whose message reaches the model. Each one says what would
work instead: the list of allowed dimensions, the known values of a dimension ("'Cluj' is not a
value of 'city'. Known values: ... Cluj-Napoca ..."), or the database's own binder error for bad
SQL. A model that gets a precise error usually fixes its call on the next try. Unexpected
exceptions are reported only as "Error executing tool ...", and their details stay in the server
log.

### 5. Typed results, annotations, resources and a prompt

Tools return Pydantic models, so clients get an output schema and structured content. Every tool is
annotated `readOnlyHint: true` and `openWorldHint: false`: it changes nothing and talks to nothing
outside the warehouse. Annotations are hints that a client may use when deciding what needs the
user's approval; the guarantees come from decisions 2 and 3. Table documentation and metric definitions are
also published as resources for clients that let users attach context, and the
`investigate_metric` prompt gives a repeatable way to explore a metric.

### 6. stdio first, HTTP carefully

Over stdio, stdout belongs to the JSON-RPC stream, so every log line, including the audit log, goes
to stderr. A stray `print` would corrupt the protocol, and `tests/test_stdio.py` runs the real
command as a subprocess to catch that.

Over HTTP the server listens on 127.0.0.1 by default and checks the `Host` and `Origin` headers, so
a web page cannot reach it through DNS rebinding. It has no authentication, so it refuses to listen
on another address unless `--allow-remote` is passed. A shared deployment would follow the MCP
authorization specification: an identity provider (Keycloak, for example) issues OAuth 2.1 access
tokens, and the server validates them as a resource server through the SDK's `TokenVerifier`.
Claims in the token could then select which tables or rows each user may see.

### 7. Metadata drift fails CI

Documentation that nobody checks goes stale. `catalog-mcp validate --data-tests` compares the
warehouse with the catalog: undocumented tables and columns, documented ones that are missing or
have another type, personal data that is present, metric expressions that no longer compile. It
also runs the data tests declared in YAML (`not_null`, `unique`, `accepted_values`, foreign keys and
grain uniqueness). CI runs it on every push, on Linux and Windows.

### 8. Deterministic synthetic data

`datagen.py` uses a seeded random generator, so every build produces the same rows. Tests can then
assert exact relationships: a metric equals a hand-written query, a breakdown adds up to the total,
Black Friday is the busiest day. The planted patterns also give a demo something real to find.

## Testing

| Layer | What it covers |
| --- | --- |
| Unit | Catalog loading and strict YAML, search ranking, the SQL guard (accepted and rejected queries), metric compilation and its error messages |
| Database | Sandbox without the guard, query interruption, row caps, JSON-friendly values, drift and data tests, reproducible builds |
| Protocol | Every tool through an in-memory MCP client: schemas, annotations, structured results, errors, resources, prompt |
| Process | The real `catalog-mcp serve` command over stdio, as a client would start it |

The HTTP transport and its `Host`/`Origin` checks were verified by hand against a running server.

## Limits and next steps

- **Search is keyword-based**, with synonyms in the YAML. Semantic search over descriptions
  (embeddings plus an approximate nearest-neighbour index such as HNSW) would handle questions that
  share no words with the catalog.
- **The warehouse is a DuckDB file.** Against BigQuery or Snowflake the layers stay the same: the
  guard switches dialect, and the sandbox becomes a read-only service account limited to an
  authorised dataset, plus a cost cap such as BigQuery's maximum bytes billed.
- **No authentication over HTTP** (see decision 6).
- **The catalog format is custom.** Exporting it to DataHub, or reading it from DataHub's API, would
  let the same server work against a real metadata platform.
- **Rebuilds are manual.** An Airflow DAG could rebuild nightly and use `validate` as a quality gate
  before publishing the new warehouse.
- **Exotic SQL is rejected.** Anything sqlglot cannot parse fails closed rather than being passed
  through.
