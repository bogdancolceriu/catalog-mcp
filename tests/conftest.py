from pathlib import Path

import pytest

from catalog_mcp.build import build_warehouse
from catalog_mcp.catalog import Catalog
from catalog_mcp.server import create_server
from catalog_mcp.warehouse import Warehouse

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def catalog_dir() -> Path:
    return ROOT / "catalog"


@pytest.fixture(scope="session")
def catalog(catalog_dir: Path) -> Catalog:
    return Catalog.load(catalog_dir)


@pytest.fixture(scope="session")
def db_path(catalog: Catalog, tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("warehouse") / "warehouse.duckdb"
    build_warehouse(catalog, path)
    return path


@pytest.fixture(scope="session")
def warehouse(db_path: Path):
    warehouse = Warehouse(db_path)
    yield warehouse
    warehouse.close()


@pytest.fixture(scope="session")
def server(catalog_dir: Path, db_path: Path):
    return create_server(catalog_dir, db_path)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
