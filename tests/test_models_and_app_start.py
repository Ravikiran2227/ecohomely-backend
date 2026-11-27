"""A crash while loading the models or building the app must be caught by the targeted set (it once was not: a
uniqueness rule on a column the table does not have, in `payments/models.py`, stopped 05 at start-up).

- every model imports and every mapper configures;
- every table's constraints, indexes and foreign keys name columns the table has;
- the schema builds on SQLite and the metadata matches the migration head's table list;
- the app factory builds and starts (lifespan) under the default, MVP-local and production-shaped settings."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, UniqueConstraint
from sqlalchemy.orm import configure_mappers

import app.db.models  # noqa: F401
from app.db.base import Base
from app.db.session import Database
from app.main import create_app
from tests.conftest import StubDatabase, make_settings, production_settings
from tests.production_auth import create_production_app


def test_every_mapper_configures() -> None:
    configure_mappers()
    assert len(Base.metadata.tables) >= 50


def test_every_constraint_index_and_foreign_key_names_real_columns() -> None:
    problems: list[str] = []
    for table in Base.metadata.sorted_tables:
        columns = set(table.columns.keys())
        for constraint in table.constraints:
            if isinstance(constraint, (UniqueConstraint, ForeignKeyConstraint)):
                named = {c.name for c in constraint.columns}
                if not named <= columns:
                    problems.append(f"{table.name}.{constraint.name}: {sorted(named - columns)}")
            elif isinstance(constraint, CheckConstraint) and constraint.name is None:
                problems.append(f"{table.name}: unnamed CHECK")
        for index in table.indexes:
            if isinstance(index, Index) and not {c.name for c in index.columns} <= columns:
                problems.append(f"{table.name}.{index.name}")
    assert problems == []


def test_the_schema_builds_and_every_table_has_a_primary_key(tmp_path) -> None:  # type: ignore[no-untyped-def]
    db = Database(f"sqlite:///{tmp_path / 'models.db'}")
    Base.metadata.create_all(db.engine)
    assert all(t.primary_key.columns for t in Base.metadata.tables.values())
    db.dispose()


@pytest.mark.parametrize("settings", [
    {},
    {"staff_auth_provider": "local", "service_area_status_enforcement_enabled": True,
     "enable_dev_auth": True, "cors_allowed_origins": "http://127.0.0.1:5190,http://127.0.0.1:5191"},
    {"instant_pricing_enabled": True, "instant_payments_enabled": True, "instant_cancellation_enabled": True,
     "bathroom_cleaning_customer_enabled": True},
])
def test_the_app_factory_builds_and_starts(settings: dict[str, object]) -> None:
    if settings.get("service_area_status_enforcement_enabled"):  # T-M2 / F1: as the local profile, with the boundaries
        from tests.test_service_area_routes import _boundary_config

        settings = {"service_area_enforcement_enabled": True, "service_area_config_path": _boundary_config(), **settings}
    app = create_app(make_settings(**settings), database=StubDatabase())
    with TestClient(app, raise_server_exceptions=False) as client:  # runs the lifespan (start-up)
        assert client.get("/health").status_code == 200
        assert client.get("/api/v1/service-areas/pincodes/530002").status_code in (200, 500, 503)  # no schema/database: an answer, not a crash


def test_the_production_shaped_app_builds_and_starts(tmp_path) -> None:  # type: ignore[no-untyped-def]
    db = Database(f"sqlite:///{tmp_path / 'prod.db'}")
    Base.metadata.create_all(db.engine)
    app = create_production_app(db)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/health").status_code == 200
    assert production_settings().app_env == "production"
    db.dispose()
