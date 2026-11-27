"""T2-M2: migration 0031 on a temporary SQLite file and T2's disposable PostgreSQL (`ECOHOMELY_TEST_POSTGRES_URL`).

- Upgrade creates `staff_department_assignments` (one row per staff member and department, a known department only,
  removed with the staff member).
- Downgrade without assignments restores 0030; with assignments it is refused and changes nothing; offline downgrade
  is refused. The schema at head matches the models."""

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

import app.db.models  # noqa: F401
from app.db.base import Base
from tests.test_evidence_migration import _config, url  # noqa: F401 - `url` is a fixture

PREVIOUS = "0030_t2_consent_ledger"
HEAD = "0031_t2_staff_departments"
REFUSED = (IntegrityError, DBAPIError)
T = "'2030-01-03 05:00:00+00'"


def _exec(url: str, sql: str) -> None:
    with create_engine(url).begin() as connection:
        if url.startswith("sqlite"):
            connection.execute(text("PRAGMA foreign_keys = ON"))
        connection.execute(text(sql))


def _scalar(url: str, sql: str) -> object:
    with create_engine(url).connect() as connection:
        return connection.execute(text(sql)).scalar()


def _staff(url: str) -> None:
    _exec(url, "INSERT INTO staff_members (id, entra_tenant_id, entra_object_id, display_name, active, created_at, "
               f"updated_at) VALUES ('stf-1', 'firebase:demo-x', 'u1', 'S1', TRUE, {T}, {T})")


def _assign(url: str, n: int, department: str = "D4", staff: str = "stf-1") -> None:
    _exec(url, "INSERT INTO staff_department_assignments (id, staff_id, department, is_head, granted_by, created_at, "
               f"updated_at) VALUES ('a-{n}', '{staff}', '{department}', TRUE, 'test', {T}, {T})")


def test_upgrade_creates_the_assignments_table_with_its_rules(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), HEAD)
    _staff(url)
    _assign(url, 1)
    _exec(url, "INSERT INTO staff_department_assignments (id, staff_id, department, granted_by) "
               "VALUES ('a-2', 'stf-1', 'D3', 'test')")  # defaults: not head, timestamps now
    assert _scalar(url, "SELECT is_head FROM staff_department_assignments WHERE id = 'a-2'") in (False, 0)
    for bad in ({"n": 3, "department": "D4"}, {"n": 4, "department": "D5"}, {"n": 5, "department": "d4"},
                {"n": 6, "staff": "stf-missing"}):
        with pytest.raises(REFUSED):
            _assign(url, **bad)  # type: ignore[arg-type]
    _exec(url, "DELETE FROM staff_members WHERE id = 'stf-1'")
    assert _scalar(url, "SELECT COUNT(*) FROM staff_department_assignments") == 0  # removed with the staff member


def test_head_matches_the_models(url: str) -> None:  # noqa: F811
    command.upgrade(_config(url), "head")
    with create_engine(url).connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_downgrade_without_assignments_restores_0030_and_reupgrades(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _staff(url)
    command.downgrade(config, PREVIOUS)
    assert "staff_department_assignments" not in set(inspect(create_engine(url)).get_table_names())
    assert _scalar(url, "SELECT COUNT(*) FROM staff_members") == 1
    command.upgrade(config, HEAD)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD


def test_downgrade_is_refused_while_assignments_exist(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    _staff(url)
    _assign(url, 1)
    with pytest.raises(RuntimeError, match="Refusing to downgrade 0031: 1 staff department assignments"):
        command.downgrade(config, PREVIOUS)
    assert _scalar(url, "SELECT version_num FROM alembic_version") == HEAD
    assert _scalar(url, "SELECT COUNT(*) FROM staff_department_assignments") == 1


def test_offline_downgrade_is_refused(url: str) -> None:  # noqa: F811
    config = _config(url)
    command.upgrade(config, HEAD)
    with pytest.raises(RuntimeError, match="Offline downgrade of 0031"):
        command.downgrade(config, f"{HEAD}:{PREVIOUS}", sql=True)
