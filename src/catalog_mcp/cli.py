"""Command line: `catalog-mcp build | validate | serve`."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from .catalog import Catalog, CatalogError

log = logging.getLogger("catalog_mcp")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    # Logs go to stderr: over stdio, stdout carries the MCP protocol and nothing else.
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        return args.handler(args)
    except (CatalogError, FileNotFoundError, RuntimeError) as exc:
        log.error("%s", exc)
        return 1


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--catalog",
        type=Path,
        default=Path(os.environ.get("CATALOG_MCP_CATALOG", "catalog")),
        help="folder with tables/*.yml and metrics.yml (default: ./catalog)",
    )
    common.add_argument(
        "--db",
        type=Path,
        default=Path(os.environ.get("CATALOG_MCP_DB", "data/warehouse.duckdb")),
        help="warehouse file (default: ./data/warehouse.duckdb)",
    )
    common.add_argument("-v", "--verbose", action="store_true", help="debug logging")

    parser = argparse.ArgumentParser(
        prog="catalog-mcp",
        description="MCP server with governed, read-only access to a warehouse and its catalog.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    build = commands.add_parser("build", parents=[common], help="generate the synthetic warehouse")
    build.add_argument("--seed", type=int, default=42, help="random seed (default: 42)")
    build.set_defaults(handler=_build)

    validate = commands.add_parser(
        "validate", parents=[common], help="check the warehouse against the catalog"
    )
    validate.add_argument(
        "--data-tests", action="store_true", help="also run the data tests declared in YAML"
    )
    validate.set_defaults(handler=_validate)

    serve = commands.add_parser("serve", parents=[common], help="run the MCP server")
    serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    serve.add_argument("--host", default="127.0.0.1", help="HTTP only (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000, help="HTTP only (default: 8000)")
    serve.add_argument("--timeout", type=float, default=10.0, help="query timeout in seconds (default: 10)")
    serve.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow HTTP on a non-loopback address. The server has no authentication, so put it behind one.",
    )
    serve.set_defaults(handler=_serve)
    return parser


def _build(args: argparse.Namespace) -> int:
    from .build import build_warehouse

    report = build_warehouse(Catalog.load(args.catalog), args.db, seed=args.seed)
    log.info("built %s", report.db_path)
    log.info("withheld as personal data: %s", ", ".join(report.withheld_columns) or "nothing")
    return 0


def _validate(args: argparse.Namespace) -> int:
    from .validate import validate
    from .warehouse import Warehouse

    catalog = Catalog.load(args.catalog)
    warehouse = Warehouse(args.db)
    try:
        issues = validate(catalog, warehouse.connection, data_tests=args.data_tests)
    finally:
        warehouse.close()
    for issue in issues:
        log.error("%s", issue)
    if issues:
        log.error("%d problem(s) found", len(issues))
        return 1
    checked = "schema, metrics and data tests" if args.data_tests else "schema and metrics"
    log.info("catalog and warehouse agree (%s checked)", checked)
    return 0


def _serve(args: argparse.Namespace) -> int:
    from mcp.server.transport_security import TransportSecuritySettings

    from .build import build_warehouse
    from .server import create_server

    if not args.db.exists():
        log.info("no warehouse at %s yet, building it first", args.db)
        build_warehouse(Catalog.load(args.catalog), args.db)
    server = create_server(args.catalog, args.db, query_timeout_s=args.timeout)

    if args.transport == "stdio":
        server.run("stdio")
        return 0

    if args.host not in LOOPBACK_HOSTS and not args.allow_remote:
        log.error(
            "Refusing to listen on %s without --allow-remote: this server has no authentication.", args.host
        )
        return 2
    # Reject requests whose Host or Origin header is not ours (protects against DNS rebinding).
    hosts = [f"{host}:*" for host in ("127.0.0.1", "localhost", "[::1]")]
    if args.host not in LOOPBACK_HOSTS:
        hosts.append(f"{args.host}:*")
    origins = [f"http://{host.removesuffix(':*')}:{args.port}" for host in hosts]
    security = TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)
    log.info("serving MCP over HTTP at http://%s:%d/mcp", args.host, args.port)
    server.run("streamable-http", host=args.host, port=args.port, transport_security=security)
    return 0
